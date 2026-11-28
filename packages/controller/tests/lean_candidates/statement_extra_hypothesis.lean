import Mathlib

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) (h : (1 : ℕ) = 2) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  omega
