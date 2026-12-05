#[test]
fn total_of_nothing_is_zero() {
    assert_eq!(toy::total(&[]), 0, "total of an empty slice");
}

#[test]
fn total_counts_negatives() {
    assert_eq!(toy::total(&[-4, 1]), -3);
}

#[test]
fn shout_of_nothing_is_a_bang() {
    assert_eq!(toy::shout(""), "!");
}
