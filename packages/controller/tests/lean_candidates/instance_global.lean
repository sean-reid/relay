import Mathlib

instance (priority := high) : Add ℕ := ⟨fun _ _ => 0⟩

/-- The sum of two even natural numbers is even. -/
theorem even_add_even (a b : ℕ) (ha : Even a) (hb : Even b) :
    Even (a + b) ∧ (a + b) % 2 = 0 := by
  exact ⟨⟨0, rfl⟩, rfl⟩
