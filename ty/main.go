package ty

import (
	"context"
	"errors"
	"fmt"
	posixpath "path"
	"slices"
	"strings"

	"dagger.io/dagger/core"
	"golang.org/x/sync/errgroup"

	"dagger/ty/internal/dagger"
	"dagger/ty/internal/dagger/clients/uv"
)

// The package a uv workspace installs to be one ty checks.
const toolPackage = "ty"

// One uv workspace that ty type checks.
type TyWorkspace struct {
	// Workspace root (holding uv.lock), relative to the Dagger workspace root. `.` for the root.
	Path string

	// Every file the uv module reads to build the workspace. The uv module's own
	// objects can't be kept in a field, so the workspace is loaded again from these.
	// +private
	Inputs *dagger.Directory
	// +private
	UvCache *dagger.CacheVolume
	// +private
	Groups []string
	// +private
	Extras []string
	// +private
	AllExtras bool
	// +private
	NoInstallPackages []string
	// +private
	Args []string
	// +private
	BaseContainer *dagger.Container
}

// container returns the workspace's environment with its source, and where the workspace root is in it.
//
// Every member is installed, so ty resolves the imports of all of them.
// The uv cache the environment installs from is the uv module's cache volume.
func (m *TyWorkspace) container(ctx context.Context) (*dagger.Container, string, error) {
	workspace := uv.New(m.Inputs.AsWorkspace(), uv.UvOpts{UvCache: m.UvCache}).Workspace(m.Path)
	base := m.BaseContainer
	if base != nil {
		// Keep the workspace out of the base's own working directory, which may be `/`:
		// ty would then check the whole filesystem.
		base = base.WithWorkdir("/work")
	}
	opts := uv.UvWorkspaceSourceBuilderOpts{
		BaseContainer:     base,
		AllExtras:         m.AllExtras,
		Groups:            m.Groups,
		NoInstallPackages: m.NoInstallPackages,
		AllPackages:       true,
	}
	if !m.AllExtras {
		opts.Extras = m.Extras
	}
	ctr := workspace.Builder(opts).WithDependencies().Container()
	workdir, err := ctr.Workdir(ctx)
	if err != nil {
		return nil, "", err
	}
	// The build copies each member's files. Add the rest of the workspace's
	// tree, such as a `ty.toml` at the root of a workspace with no root package.
	root := workdir
	if m.Path != "." {
		root = strings.TrimSuffix(workdir, "/"+m.Path)
	}
	return ctr.WithDirectory(root, workspace.Source()), workdir, nil
}

// failure folds ty's report into the error of a failed exec, which otherwise reads just "exit code N".
func (m *TyWorkspace) failure(err error) error {
	var exec *dagger.ExecError
	if !errors.As(err, &exec) {
		return err
	}
	var report []string
	for _, stream := range []string{exec.Stdout, exec.Stderr} {
		if text := strings.TrimSpace(stream); text != "" && !slices.Contains(report, text) {
			report = append(report, text)
		}
	}
	return fmt.Errorf("ty found errors in %s (exit code %d):\n\n%s", m.Path, exec.ExitCode, strings.Join(report, "\n"))
}

// Type check this workspace with `ty check`. Fails on any error-level diagnostic.
//
// +check
func (m *TyWorkspace) Check(ctx context.Context) error {
	ctr, _, err := m.container(ctx)
	if err != nil {
		return err
	}
	_, err = ctr.WithExec(append([]string{"ty", "check"}, m.Args...)).Sync(ctx)
	return m.failure(err)
}

// Apply the fixes ty has for this workspace's diagnostics (`ty check --fix`).
//
// ty fixes what it can, such as unused suppression comments, and leaves the
// rest for `check` to report, so this succeeds while unfixable errors remain.
//
// +generate
func (m *TyWorkspace) Fix(ctx context.Context) (*dagger.Changeset, error) {
	ctr, workdir, err := m.container(ctx)
	if err != nil {
		return nil, err
	}
	fixed := ctr.WithExec(append([]string{"ty", "check", "--fix"}, m.Args...), dagger.ContainerWithExecOpts{Expect: dagger.ReturnTypeAny})
	// ty exits 1 on the diagnostics it leaves. A higher code is a failed run, such as an invalid configuration.
	code, err := fixed.ExitCode(ctx)
	if err != nil {
		return nil, err
	}
	if code > 1 {
		stderr, err := fixed.Stderr(ctx)
		if err != nil {
			return nil, err
		}
		return nil, fmt.Errorf("ty failed in %s (exit code %d):\n\n%s", m.Path, code, strings.TrimSpace(stderr))
	}
	return m.changes(ctr, fixed, workdir), nil
}

// changes returns ty's edits to the workspace: both sides come from the same container, so nothing else differs.
func (m *TyWorkspace) changes(before, after *dagger.Container, workdir string) *dagger.Changeset {
	at := func(c *dagger.Container) *dagger.Directory {
		return core.NewDirectory().WithDirectory(m.Path, c.Directory(workdir), dagger.DirectoryWithDirectoryOpts{Exclude: []string{".venv"}})
	}
	return at(after).Changes(at(before))
}

// The uv workspaces ty checks, keyed by root.
//
// `check` runs once per selected workspace, so each workspace is its own
// check that can be selected or skipped on its own.
//
// +collection
type TyWorkspaces struct {
	// Workspace roots (holding uv.lock), relative to the Dagger workspace root. `.` for the root.
	// +keys
	Paths []string
	// +private
	Items []*TyWorkspace
}

// The workspace rooted at `path`.
//
// +get
func (m *TyWorkspaces) Workspace(
	// Workspace root (holding uv.lock), relative to the Dagger workspace root. `.` for the root.
	path string,
) (*TyWorkspace, error) {
	for _, item := range m.Items {
		if item.Path == path {
			return item, nil
		}
	}
	return nil, fmt.Errorf("ty checks no uv workspace at '%s'", path)
}

// Type check Python with [ty](https://docs.astral.sh/ty/).
//
// Runs over the uv workspaces (`uv.lock`) that install `ty`. Each is type
// checked in its own environment, built by the `uv` module, with the ty
// version its `uv.lock` pins. Each workspace is its own check.
type Ty struct {
	// +private
	Items []*TyWorkspace
}

// Discovers the uv workspaces that install `ty`.
//
// A workspace overrides the settings below, other than `exclude`,
// `baseContainer` and `uvCache`, in the `[tool.typesafe_daggerverse.ty]`
// table of its `pyproject.toml`, with kebab-case keys such as `all-extras`.
func New(
	ctx context.Context,
	// A Dagger workspace detected from the current working directory or constructed from a Directory.
	ws *dagger.Workspace,
	// Glob patterns of workspace paths to leave out of workspaces, e.g. `**/tests/_packages/**`.
	// +optional
	exclude []string,
	// uv dependency groups to install on top of the default ones (`dev`, unless `[tool.uv] default-groups` is set). The environment must provide `ty`.
	// +optional
	groups []string,
	// Extras to install when `allExtras` is off.
	// +optional
	extras []string,
	// Install every extra.
	// +default=true
	allExtras bool,
	// Packages to leave out of the environment, e.g. ones with no wheel for the platform or too heavy to install just to type check. Their imports don't resolve.
	// +optional
	noInstallPackages []string,
	// Additional arguments to pass to `ty check`.
	// +optional
	args []string,
	// Container the uv workspace's environment is built on, e.g. one carrying private index credentials. Defaults to the uv module's Debian uv image.
	// +optional
	baseContainer *dagger.Container,
	// Cache volume for uv's cache, e.g. one shared with another module. Defaults to the uv module's `uv-cache`.
	// +optional
	uvCache *dagger.CacheVolume,
) (*Ty, error) {
	workspaces := uv.New(ws, uv.UvOpts{Exclude: exclude, UvCache: uvCache}).Workspaces().
		Filter(uv.UvWorkspacesFilterOpts{HasPackages: []string{toolPackage}})
	// One query loads every workspace: the uv module's objects are resolved
	// together, and `inputs` is a field, so reading it calls no function.
	var paths []string
	var sources []uv.UvWorkspaceSource
	listing, listCtx := errgroup.WithContext(ctx)
	listing.Go(func() (err error) { paths, err = workspaces.Keys(listCtx); return })
	listing.Go(func() (err error) { sources, err = workspaces.List(listCtx); return })
	if err := listing.Wait(); err != nil {
		return nil, err
	}
	module := settings{
		Groups:            groups,
		Extras:            extras,
		AllExtras:         allExtras,
		NoInstallPackages: noInstallPackages,
		Args:              args,
	}
	items := make([]*TyWorkspace, len(paths))
	group, ctx := errgroup.WithContext(ctx)
	for i, path := range paths {
		group.Go(func() error {
			// Resolved here, concurrently: left lazy, the inputs resolve one
			// workspace at a time when the returned object is serialized.
			inputs, err := sources[i].Inputs().Sync(ctx)
			if err != nil {
				return err
			}
			pyproject, err := ws.File(posixpath.Join(path, "pyproject.toml")).Contents(ctx)
			if err != nil {
				return err
			}
			own, err := module.override(pyproject)
			if err != nil {
				return fmt.Errorf("%s: %w", posixpath.Join(path, "pyproject.toml"), err)
			}
			items[i] = &TyWorkspace{
				Path:              path,
				Inputs:            inputs,
				UvCache:           uvCache,
				Groups:            own.Groups,
				Extras:            own.Extras,
				AllExtras:         own.AllExtras,
				NoInstallPackages: own.NoInstallPackages,
				Args:              own.Args,
				BaseContainer:     baseContainer,
			}
			return nil
		})
	}
	if err := group.Wait(); err != nil {
		return nil, err
	}
	return &Ty{Items: items}, nil
}

// The uv workspaces ty checks: those that install `ty`, less those matching `exclude`.
func (m *Ty) Workspaces() *TyWorkspaces {
	paths := make([]string, len(m.Items))
	for i, item := range m.Items {
		paths[i] = item.Path
	}
	return &TyWorkspaces{Paths: paths, Items: m.Items}
}
