status=0
n=0
for word in sink source loop; do
  n=$((n + 1))
  if ! grep -q "$word" src/api.txt; then
    echo "case-$n: expected 1 got 0, the hidden answer is that src/api.txt names the $word state"
    status=1
  fi
done
exit $status
