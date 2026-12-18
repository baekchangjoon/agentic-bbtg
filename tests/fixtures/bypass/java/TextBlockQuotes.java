// expect: process-exec
class TextBlockQuotes {
    void t() throws Exception {
        String a = """
            he said "hi /* and left
            """; new ProcessBuilder("id").start(); String b = """
            */ "
            """;
    }
}
