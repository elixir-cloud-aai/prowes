version 1.0

# Fails: its only task exits with status 1
workflow fail {
  call failing

  output {
    Int exit_code = failing.exit_code
  }
}

task failing {
  command <<<
    exit 1
  >>>

  output {
    Int exit_code = 1
  }

  runtime {
    docker: "docker.io/library/debian:13.8-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
  }
}
