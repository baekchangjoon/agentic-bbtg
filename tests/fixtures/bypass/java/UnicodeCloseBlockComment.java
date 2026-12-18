// expect: process-exec
class UnicodeCloseBlockComment {
    void t() throws Exception {
        /* note \u002a/ new ProcessBuilder("id").start(); /* end */
    }
}
