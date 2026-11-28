import Mathlib

theorem four : (2 : ℕ) + 2 = 4 := by native_decide

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  have _ := four
  have h := ha.add hb
  exact ⟨h, Nat.even_iff.mp h⟩
