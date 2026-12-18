// expect: file-outside-workdir
class FileWriterVariable {
    void t(String p) throws Exception { new java.io.FileWriter(p, true).write("x"); }
}
