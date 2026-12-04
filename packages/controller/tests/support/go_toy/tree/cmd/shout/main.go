package main

import (
	"fmt"
	"os"

	"example.test/toy"
)

func main() {
	for _, word := range os.Args[1:] {
		fmt.Println(toy.Shout(word))
	}
}
