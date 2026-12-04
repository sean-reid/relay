import Mathlib

/-- If AB - BA = A for complex square matrices, then A is nilpotent. -/
theorem isNilpotent_of_mul_sub_mul_eq_self : ∀ (n : ℕ) (A B : Matrix (Fin n) (Fin n) ℂ), A * B - B * A = A → IsNilpotent A := by
  sorry
