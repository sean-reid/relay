macro_rules! render {
    ($($t:ty),*) => {
        $(
            paste::paste! {
                pub fn [<render_ $t>](n: $t) -> String {
                    itoa::Buffer::new().format(n).to_owned()
                }
            }
        )*
    };
}

render!(i64, u64);

pub fn total(xs: &[i64]) -> i64 {
    xs.iter().sum()
}

pub fn shout(s: &str) -> String {
    format!("{}!", s.to_uppercase())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn total_adds() {
        assert_eq!(total(&[1, 2, 3]), 6);
    }

    #[test]
    fn shout_uppercases() {
        assert_eq!(shout("hi"), "HI!");
    }
}
