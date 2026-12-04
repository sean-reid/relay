package toy

import (
	"example.test/adder"
	"example.test/words"
)

func Total(xs []int) int {
	return adder.Sum(xs...)
}

func Shout(s string) string {
	return words.Upper(s) + "!"
}
