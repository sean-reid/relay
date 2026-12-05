package holdout_test

import (
	"testing"

	"example.test/toy"
)

func TestTotalEmpty(t *testing.T) {
	if got := toy.Total(nil); got != 0 {
		t.Errorf("Total(nil) = %d, want 0", got)
	}
}

func TestTotalNegative(t *testing.T) {
	if got := toy.Total([]int{-4, 1}); got != -3 {
		t.Errorf("Total = %d, want -3", got)
	}
}

func TestShoutEmpty(t *testing.T) {
	if got := toy.Shout(""); got != "!" {
		t.Errorf("Shout = %q, want %q", got, "!")
	}
}
