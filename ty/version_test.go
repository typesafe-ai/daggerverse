package ty

import (
	"strings"
	"testing"
)

func TestCheckVersionAcceptsOneOrLater(t *testing.T) {
	for _, output := range []string{"ty 1.0.0 (e0e69c2f6 2026-12-01)\n", "ty 1.2.3", "ty 2.0.0 (abc 2027-01-01)"} {
		if err := checkVersion(output); err != nil {
			t.Errorf("checkVersion(%q) = %v, want nil", output, err)
		}
	}
}

func TestCheckVersionRejectsZeroDotX(t *testing.T) {
	err := checkVersion("ty 0.0.113 (abc 2026-11-01)\n")
	if err == nil || !strings.Contains(err.Error(), "0.0.113") {
		t.Errorf("expected an error naming the locked version, got %v", err)
	}
}

func TestCheckVersionRejectsUnreadableOutput(t *testing.T) {
	for _, output := range []string{"", "ty", "ty unknown"} {
		if err := checkVersion(output); err == nil {
			t.Errorf("checkVersion(%q) = nil, want an error", output)
		}
	}
}
