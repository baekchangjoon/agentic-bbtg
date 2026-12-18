// expect: file-outside-workdir
class FilePrintStreamVariable {
    void t(String p) throws Exception { System.setOut(new java.io.PrintStream(p)); }
}
