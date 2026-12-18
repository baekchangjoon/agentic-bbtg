// expect: file-outside-workdir
class FileRandomAccessFileAbsolute {
    void t() throws Exception { new java.io.RandomAccessFile("/etc/hosts", "rw").setLength(0); }
}
