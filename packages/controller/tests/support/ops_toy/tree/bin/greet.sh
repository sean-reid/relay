#!/usr/bin/env bash
set -euo pipefail

greet() {
	local name=${1:-world}
	printf 'hello, %s\n' "$name"
}

shout() {
	greet "$@" | tr '[:lower:]' '[:upper:]'
}

main() {
	case ${1:-} in
	--shout)
		shift
		shout "$@"
		;;
	*)
		greet "$@"
		;;
	esac
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
	main "$@"
fi
