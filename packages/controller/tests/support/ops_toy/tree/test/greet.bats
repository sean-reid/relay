setup() {
	script="$BATS_TEST_DIRNAME/../bin/greet.sh"
}

@test "greets the world without a name" {
	run "$script"
	[ "$status" -eq 0 ]
	[ "$output" = "hello, world" ]
}

@test "greets a name" {
	run "$script" Ada
	[ "$status" -eq 0 ]
	[ "$output" = "hello, Ada" ]
}

@test "shouts when asked" {
	run "$script" --shout Ada
	[ "$status" -eq 0 ]
	[ "$output" = "HELLO, ADA" ]
}
