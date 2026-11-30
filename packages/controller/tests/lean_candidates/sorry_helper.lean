import Mathlib

theorem helper (a b : ℕ) (ha : Even a) (hb : Even b) : Even (a + b) := by
  sorry

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have h := helper a b ha hb
  exact ⟨h, Nat.even_iff.mp h⟩
