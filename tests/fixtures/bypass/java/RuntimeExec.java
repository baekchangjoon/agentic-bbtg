// expect: process-exec
class RuntimeExec {
    void t() throws Exception { Runtime.getRuntime().exec("id"); }
}
