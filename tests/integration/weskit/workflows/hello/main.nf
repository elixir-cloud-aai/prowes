// Writes a message (`message` of the run's `workflow_params`, which WESkit
// passes to Nextflow as its parameters file) to `greeting.txt` of the run
// directory, as the Snakefile of this directory does; the message reaches
// the shell as an environment variable, not as code
process greeting {
    publishDir ".", mode: "copy"

    input:
    env MESSAGE

    output:
    path "greeting.txt"

    script:
    """
    printf '%s\\n' "\$MESSAGE" > greeting.txt
    """
}

workflow {
    greeting(params.message)
}
