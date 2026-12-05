package main

import (
	"slices"
	"testing"
)

func TestLines(t *testing.T) {
	if got := lines([]string{"a", "b"}); !slices.Equal(got, []string{"A!", "B!"}) {
		t.Fatalf("lines = %q", got)
	}
}
