version 1.0

# Writes a message (`message` of the run's `workflow_params`) to
# `greeting.txt`, an output of the run. The message reaches the task as a
# file, never as shell code.
workflow hello {
  input {
    String message
  }

  call greeting {
    input:
      message = message
  }

  output {
    File greeting_file = greeting.greeting_file
  }
}

task greeting {
  input {
    String message
  }

  command <<<
    cat "~{write_lines([message])}" > greeting.txt
  >>>

  output {
    File greeting_file = "greeting.txt"
  }

  runtime {
    docker: "docker.io/library/debian:13.8-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
  }
}
