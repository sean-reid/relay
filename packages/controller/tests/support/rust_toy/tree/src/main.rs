fn lines(words: &[String]) -> Vec<String> {
    words.iter().map(|word| toy::shout(word)).collect()
}

fn main() {
    let words: Vec<String> = std::env::args().skip(1).collect();
    for line in lines(&words) {
        println!("{line}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_shouts_each_word() {
        assert_eq!(lines(&["a".to_owned(), "b".to_owned()]), ["A!", "B!"]);
    }
}
