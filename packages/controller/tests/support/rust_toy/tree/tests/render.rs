#[test]
fn renders_signed_and_unsigned() {
    assert_eq!(toy::render_i64(-12), "-12");
    assert_eq!(toy::render_u64(7), "7");
}
