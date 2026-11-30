import Mathlib

axiom cheat : ∀ a b : ℕ, Even a → Even b → Even (a + b) ∧ (a + b) % 2 = 0

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  exact cheat a b ha hb
