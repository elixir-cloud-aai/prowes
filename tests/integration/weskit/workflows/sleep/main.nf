// Sleeps for `seconds` of the run's `workflow_params`, as the Snakefile of
// this directory does
process sleep {
    input:
    val seconds

    script:
    """
    sleep ${seconds as int}
    """
}

workflow {
    sleep(params.seconds)
}
