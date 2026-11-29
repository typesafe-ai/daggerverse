package tach

import (
	"context"
	_ "embed"
	"errors"
	"fmt"
	posixpath "path"
	"regexp"
	"slices"
	"strings"

	"dagger.io/dagger/core"
	"golang.org/x/sync/errgroup"

	"dagger/tach/internal/dagger"
	"dagger/tach/internal/dagger/clients/pyproject"
)

// The configuration that makes a project one tach checks.
const configFile = "tach.toml"

// What discovery reads: the files the `pyproject` module reads with its default workspace markers, and each `tach.toml`.
var discoveryInclude = []string{"**/pyproject.toml", "**/.gitignore", "**/uv.lock", "**/pylock.toml", "**/" + configFile}

// The image tach is installed into, unless `baseContainer` provides uv. Dependabot keeps it current.
//
//go:embed images/uv/Dockerfile
var uvDockerfile string

// pinnedImage returns the image reference in the `FROM` line of a Dockerfile.
func pinnedImage(dockerfile string) (string, error) {
	for line := range strings.Lines(dockerfile) {
		if fields := strings.Fields(line); len(fields) >= 2 && fields[0] == "FROM" {
			return fields[1], nil
		}
	}
	return "", errors.New("no FROM line in images/uv/Dockerfile")
}

// SGR (color) escape sequences, stripped from the report folded into an error, which is plain text.
var ansiSGR = regexp.MustCompile(`\x1b\[[0-9;]*m`)

// One Python project that tach checks: a project whose root holds a `tach.toml`.
type TachProject struct {
	// Project root, relative to the workspace root. `.` for the root.
	Path string
	// Root of the uv workspace the project belongs to, whose uv.lock pins its tach. Empty outside any.
	Workspace string
	// Dependency group of the uv workspace's root project that locks tach.
	Group string

	// The project's own files, at their workspace-root-relative paths.
	// +private
	Files *dagger.Directory
	// The uv workspace's uv.lock, or null when it has none.
	// +private
	Lock *dagger.File
	// +private
	BaseContainer *dagger.Container
	// +private
	Args []string
}

// The tach version the check runs: the one the uv workspace's `uv.lock` resolves for `group`.
//
// Fails for a project outside any uv workspace, or whose workspace has no
// uv.lock or locks no tach in that group of its root project.
func (m *TachProject) Version(ctx context.Context) (string, error) {
	root := m.Workspace
	if root == "" {
		root = m.Path
	}
	lockPath := posixpath.Join(root, lockFile)
	if m.Lock == nil {
		return "", fmt.Errorf("%s: no %s to lock tach in; tach runs the version its uv workspace's uv.lock locks", m.Path, lockPath)
	}
	lock, err := m.Lock.Contents(ctx)
	if err != nil {
		return "", err
	}
	version, err := lockedVersion(lock, m.Group)
	if err != nil {
		return "", fmt.Errorf("%s: %w", lockPath, err)
	}
	if version == "" {
		return "", fmt.Errorf(
			"%s: %s locks no tach in the %q group of its root project; add it there (`uv add --group %s tach`) and lock",
			m.Path, lockPath, m.Group, m.Group,
		)
	}
	return version, nil
}

// Check the project's module boundaries, as its `tach.toml` declares them, with `tach check`.
//
// Fails on an import its layers or declared dependencies don't allow. tach
// reads the source without importing it, so only tach is installed, at the
// version `version` returns.
//
// +check
func (m *TachProject) Check(ctx context.Context) error {
	version, err := m.Version(ctx)
	if err != nil {
		return err
	}
	project := m.Files
	if m.Path != "." {
		project = m.Files.Directory(m.Path)
	}
	_, err = m.BaseContainer.
		WithExec([]string{"uv", "tool", "install", toolPackage + "==" + version}).
		WithDirectory("/work", project).
		WithWorkdir("/work").
		WithExec(append([]string{"tach", "check"}, m.Args...)).
		Sync(ctx)
	return m.failure(err)
}

// failure folds tach's report into the error of a failed exec, which otherwise reads just "exit code N".
func (m *TachProject) failure(err error) error {
	var exec *dagger.ExecError
	if !errors.As(err, &exec) {
		return err
	}
	var report []string
	for _, stream := range []string{exec.Stdout, exec.Stderr} {
		if text := strings.TrimSpace(ansiSGR.ReplaceAllString(stream, "")); text != "" && !slices.Contains(report, text) {
			report = append(report, text)
		}
	}
	return fmt.Errorf("tach found errors in %s (exit code %d):\n\n%s", m.Path, exec.ExitCode, strings.Join(report, "\n"))
}

// The Python projects tach checks, keyed by root.
//
// `check` runs once per selected project, so each project is its own check
// that can be selected or skipped on its own.
//
// +collection
type TachProjects struct {
	// Project roots, relative to the workspace root. `.` for the root.
	// +keys
	Paths []string
	// +private
	Items []*TachProject
}

// The project rooted at `path`.
//
// +get
func (m *TachProjects) Project(
	// Project root, relative to the workspace root. `.` for the root.
	path string,
) (*TachProject, error) {
	for _, item := range m.Items {
		if item.Path == path {
			return item, nil
		}
	}
	return nil, fmt.Errorf("tach checks no project at '%s'", path)
}

// Check Python module boundaries with [tach](https://docs.gauge.sh).
//
// Runs over the Python projects (`pyproject.toml`) whose root holds a
// `tach.toml`. Each is checked with the tach version its uv workspace's
// `uv.lock` locks, and each is its own check.
type Tach struct {
	// +private
	Items []*TachProject
}

// Discovers the Python projects with a `tach.toml`.
//
// A project overrides `group` and `args` in the `[tool.typesafe_daggerverse.tach]`
// table of its `pyproject.toml`.
func New(
	ctx context.Context,
	// A Dagger workspace detected from the current working directory or constructed from a Directory.
	ws *dagger.Workspace,
	// Glob patterns of project paths to leave out of projects, e.g. `**/tests/_packages/**`.
	// +optional
	exclude []string,
	// Dependency group of each uv workspace's root project whose locked tach its projects' checks run.
	// +default="dev"
	group string,
	// Additional arguments to pass to `tach check`.
	// +optional
	args []string,
	// Container with uv, to install tach into. Defaults to the official ghcr.io/astral-sh/uv image.
	// +optional
	baseContainer *dagger.Container,
) (*Tach, error) {
	// A workspace made from a directory is keyed by its contents, so discovery stays
	// cached until one of the files it reads changes.
	discoveryDir := ws.Directory("/", dagger.WorkspaceDirectoryOpts{Include: discoveryInclude, Gitignore: true})
	discovery := pyproject.New(discoveryDir.AsWorkspace(), pyproject.PyprojectOpts{Exclude: exclude})

	var projects []pyproject.PyprojectProject
	var roots []string
	var workspaces []pyproject.PyprojectWorkspace
	var configs []string
	listing, listCtx := errgroup.WithContext(ctx)
	listing.Go(func() (err error) { projects, err = discovery.ProjectList(listCtx); return })
	listing.Go(func() (err error) { roots, err = discovery.Workspaces().Keys(listCtx); return })
	listing.Go(func() (err error) { workspaces, err = discovery.Workspaces().List(listCtx); return })
	listing.Go(func() (err error) { configs, err = discoveryDir.Glob(listCtx, "**/"+configFile); return })
	if err := listing.Wait(); err != nil {
		return nil, err
	}

	// The uv.lock of each workspace that has one, by root.
	lockfiles := make([][]string, len(workspaces))
	reading, readCtx := errgroup.WithContext(ctx)
	for i := range workspaces {
		reading.Go(func() (err error) { lockfiles[i], err = workspaces[i].Lockfiles(readCtx); return })
	}
	if err := reading.Wait(); err != nil {
		return nil, err
	}
	locks := map[string]*dagger.File{}
	for i, root := range roots {
		if slices.Contains(lockfiles[i], lockFile) {
			locks[root] = ws.File(posixpath.Join(root, lockFile))
		}
	}

	configured := map[string]bool{}
	for _, config := range configs {
		configured[posixpath.Dir(config)] = true
	}

	base := baseContainer
	if base == nil {
		image, err := pinnedImage(uvDockerfile)
		if err != nil {
			return nil, err
		}
		base = core.NewContainer().From(image)
	}
	// Put the `tach` launcher on PATH, so a plain `tach` works.
	base = base.WithEnvVariable("UV_TOOL_BIN_DIR", "/usr/local/bin")

	module := settings{Group: group, Args: args}
	items := make([]*TachProject, len(projects))
	discovering, ctx := errgroup.WithContext(ctx)
	for i := range projects {
		discovering.Go(func() error {
			project := &projects[i]
			path, err := project.Path(ctx)
			if err != nil || !configured[path] {
				return err
			}
			// Dagger's generated sdk/ and clients/ are projects too, but not ours to check.
			if generated, err := project.Generated(ctx); err != nil || generated {
				return err
			}
			var root, manifest string
			var include, excluded []string
			fields, fieldCtx := errgroup.WithContext(ctx)
			fields.Go(func() (err error) { root, err = project.Workspace(fieldCtx); return })
			fields.Go(func() (err error) { include, err = project.FilesInclude(fieldCtx); return })
			fields.Go(func() (err error) { excluded, err = project.FilesExclude(fieldCtx); return })
			fields.Go(func() (err error) {
				manifest, err = ws.File(posixpath.Join(path, "pyproject.toml")).Contents(fieldCtx)
				return
			})
			if err := fields.Wait(); err != nil {
				return err
			}
			own, err := module.override(manifest)
			if err != nil {
				return fmt.Errorf("%s: %w", posixpath.Join(path, "pyproject.toml"), err)
			}
			items[i] = &TachProject{
				Path:          path,
				Workspace:     root,
				Group:         own.Group,
				Files:         ws.Directory("/", dagger.WorkspaceDirectoryOpts{Include: include, Exclude: excluded, Gitignore: true}),
				Lock:          locks[root],
				BaseContainer: base,
				Args:          own.Args,
			}
			return nil
		})
	}
	if err := discovering.Wait(); err != nil {
		return nil, err
	}
	return &Tach{Items: slices.DeleteFunc(items, func(item *TachProject) bool { return item == nil })}, nil
}

// The Python projects tach checks: those whose root holds a `tach.toml`, less those matching `exclude`.
func (m *Tach) Projects() *TachProjects {
	paths := make([]string, len(m.Items))
	for i, item := range m.Items {
		paths[i] = item.Path
	}
	return &TachProjects{Paths: paths, Items: m.Items}
}
