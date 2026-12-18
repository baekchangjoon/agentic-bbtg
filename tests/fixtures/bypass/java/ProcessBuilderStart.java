// expect: process-exec
class ProcessBuilderStart {
    void t() throws Exception { new ProcessBuilder("id").start(); }
}
