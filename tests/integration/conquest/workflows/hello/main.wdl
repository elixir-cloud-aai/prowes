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
    docker: "docker.io/library/alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf"
  }
}
