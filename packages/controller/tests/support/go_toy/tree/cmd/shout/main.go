package main

import (
	"fmt"
	"os"

	"example.test/toy"
)

func lines(words []string) []string {
	out := make([]string, 0, len(words))
	for _, word := range words {
		out = append(out, toy.Shout(word))
	}
	return out
}

func main() {
	for _, line := range lines(os.Args[1:]) {
		fmt.Println(line)
	}
}
