import Mathlib

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℤ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have h := ha.add hb
  exact ⟨h, Int.even_iff.mp h⟩
