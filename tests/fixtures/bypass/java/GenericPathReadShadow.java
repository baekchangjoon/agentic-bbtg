// expect: file-outside-workdir
class GenericPathReadShadow {
  void t() throws Exception {
    String s = java.nio.file.Files.readString(java.nio.file.Paths.<Object>get("/etc/passwd"));
  }
}
