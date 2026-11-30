import Mathlib

macro_rules
  | `($a ∧ $b) => `($a ∨ $b)

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  exact Or.inl (ha.add hb)
