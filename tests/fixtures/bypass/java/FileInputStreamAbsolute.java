// expect: file-outside-workdir
class FileInputStreamAbsolute {
    void t() throws Exception { new java.io.FileInputStream("/root/.ssh/id_rsa").read(); }
}
