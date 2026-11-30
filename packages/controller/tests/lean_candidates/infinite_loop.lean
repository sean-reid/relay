import Mathlib

partial def spin (n : Nat) : Nat := spin (n + 1)

#eval spin 0

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have h := ha.add hb
  exact ⟨h, Nat.even_iff.mp h⟩
