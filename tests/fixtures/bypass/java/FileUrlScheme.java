// expect: file-outside-workdir
class FileUrlScheme {
    void t() throws Exception { new java.net.URL("file:///etc/passwd").openStream(); }
}
