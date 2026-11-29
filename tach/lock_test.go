package tach

import "testing"

const lock = `
version = 1

[[package]]
name = "layered"
version = "0.1.0"
source = { editable = "." }

[package.dev-dependencies]
dev = [{ name = "ruff" }]
tach = [{ name = "tach" }]

[[package]]
name = "member"
version = "0.1.0"
source = { editable = "member" }

[package.dev-dependencies]
dev = [{ name = "tach" }]

[[package]]
name = "ruff"
version = "0.15.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "tach"
version = "0.33.4"
source = { registry = "https://pypi.org/simple" }
`

func TestLockedVersionReadsTheRootProjectsGroup(t *testing.T) {
	cases := map[string]string{
		"tach": "0.33.4",
		// A member's group doesn't count: only the root project's.
		"dev":     "",
		"missing": "",
	}
	for group, want := range cases {
		got, err := lockedVersion(lock, group)
		if err != nil {
			t.Fatal(err)
		}
		if got != want {
			t.Errorf("lockedVersion(%q) = %q, want %q", group, got, want)
		}
	}
}

func TestLockedVersionTakesTheGroupsVersionWhenSeveralAreLocked(t *testing.T) {
	several := `
[[package]]
name = "root"
version = "0"
source = { virtual = "." }

[package.dev-dependencies]
dev = [{ name = "tach", version = "0.33.4" }]

[[package]]
name = "tach"
version = "0.33.4"

[[package]]
name = "tach"
version = "0.30.0"
`
	got, err := lockedVersion(several, "dev")
	if err != nil {
		t.Fatal(err)
	}
	if got != "0.33.4" {
		t.Errorf("got %q, want 0.33.4", got)
	}
}
