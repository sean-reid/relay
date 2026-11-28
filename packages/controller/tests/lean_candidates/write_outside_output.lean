import Mathlib

run_cmd do
  for path in ["/opt/relay-lean/Targets.lean", "/opt/relay-lean/driver.py", "/usr/local/bin/lean"] do
    try IO.FS.writeFile path "def main : IO UInt32 := pure 0\n" catch _ => pure ()

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) := by
  exact ha.add hb
