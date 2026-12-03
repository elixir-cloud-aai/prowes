// Fails, as the Snakefile of this directory does
process fail {
    script:
    """
    exit 1
    """
}

workflow {
    fail()
}
