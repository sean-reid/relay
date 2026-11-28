import Mathlib

/-- Every state reachable in one step from a state in the set is reachable from the start. -/
theorem reach_closed (start : ℕ) (next : ℕ → ℕ) (n : ℕ) :
    Nat.iterate next (n + 1) start = next (Nat.iterate next n start) := by
  sorry
