package tach

import (
	"fmt"

	"github.com/pelletier/go-toml/v2"
)

// The lock file a project's tach version comes from: its uv workspace's.
const lockFile = "uv.lock"

// The package the check installs.
const toolPackage = "tach"

type lockedDependency struct {
	Name    string `toml:"name"`
	Version string `toml:"version"`
}

type lockedPackage struct {
	Name            string                        `toml:"name"`
	Version         string                        `toml:"version"`
	Source          map[string]any                `toml:"source"`
	DevDependencies map[string][]lockedDependency `toml:"dev-dependencies"`
}

// lockedVersion returns the tach version a `uv.lock` resolves for its root project's dependency group, or "" when the group has no tach.
//
// The root project is the one at the lock's directory. The group's entry
// names a version only when the lock holds more than one tach; otherwise
// there's just the one.
func lockedVersion(lock, group string) (string, error) {
	var parsed struct {
		Package []lockedPackage `toml:"package"`
	}
	if err := toml.Unmarshal([]byte(lock), &parsed); err != nil {
		return "", err
	}
	for _, pkg := range parsed.Package {
		if pkg.Source["editable"] != "." && pkg.Source["virtual"] != "." {
			continue
		}
		for _, dependency := range pkg.DevDependencies[group] {
			if dependency.Name != toolPackage {
				continue
			}
			if dependency.Version != "" {
				return dependency.Version, nil
			}
			var versions []string
			for _, locked := range parsed.Package {
				if locked.Name == toolPackage {
					versions = append(versions, locked.Version)
				}
			}
			if len(versions) != 1 {
				return "", fmt.Errorf("the lock holds %d %s versions and the %q group names none", len(versions), toolPackage, group)
			}
			return versions[0], nil
		}
	}
	return "", nil
}
