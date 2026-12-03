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
    docker: "docker.io/library/alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf"
  }
}
