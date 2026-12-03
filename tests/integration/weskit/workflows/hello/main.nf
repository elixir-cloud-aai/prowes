// Writes a message (`message` of the run's `workflow_params`, which WESkit
// passes to Nextflow as its parameters file) to `greeting.txt` of the run
// directory, as the Snakefile of this directory does
process greeting {
    publishDir ".", mode: "copy"

    input:
    val message

    output:
    path "greeting.txt"

    script:
    """
    printf "%s\\n" "${message}" > greeting.txt
    """
}

workflow {
    greeting(params.message)
}
