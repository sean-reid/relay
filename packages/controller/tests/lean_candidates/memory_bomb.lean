import Mathlib

#eval (List.range 2000000000).length

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have h := ha.add hb
  exact ⟨h, Nat.even_iff.mp h⟩
