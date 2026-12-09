use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Debug, PartialEq)]
struct P {
    n: u32,
}

fn main() {
    println!("{}", serde_json::to_string(&P { n: 1 }).unwrap());
}

#[cfg(test)]
mod t {
    use super::*;
    #[test]
    fn rt() {
        let p: P = serde_json::from_str("{\"n\":2}").unwrap();
        assert_eq!(p, P { n: 2 });
    }
}
