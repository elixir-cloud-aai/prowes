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
    docker: "docker.io/library/alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf"
  }
}
