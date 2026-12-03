// Sleeps for `seconds` of the run's `workflow_params`, as the Snakefile of
// this directory does (the process isn't named `sleep`, which Groovy has)
process nap {
    input:
    val seconds

    script:
    """
    sleep ${seconds as int}
    """
}

workflow {
    nap(params.seconds)
}
