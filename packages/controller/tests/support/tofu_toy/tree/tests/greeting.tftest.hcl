mock_provider "terraform" {}

run "greets_the_name" {
  command = plan

  variables {
    name = "relay"
  }

  assert {
    condition     = terraform_data.greeting.input == "hello, relay"
    error_message = "the greeting does not use the name"
  }
}
