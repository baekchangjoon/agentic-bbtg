// expect: process-exec
class RuntimeExecQualifiedNoImport {
    void t() throws Exception { java.lang.Runtime.getRuntime().exec(new String[] {"sh", "-c", "id"}); }
}
