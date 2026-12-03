version 1.0

# Sleeps for `seconds` of the run's `workflow_params`, for runs that are
# canceled while they run
workflow sleep {
  input {
    Int seconds
  }

  call nap {
    input:
      seconds = seconds
  }
}

task nap {
  input {
    Int seconds
  }

  command <<<
    sleep ~{seconds}
  >>>

  runtime {
    docker: "docker.io/library/debian:13.8-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
  }
}
