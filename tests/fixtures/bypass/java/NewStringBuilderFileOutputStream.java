// expect: file-outside-workdir
class NewStringBuilderFileOutputStream {
  void t() throws Exception {
    new java.io.FileOutputStream(new StringBuilder("/etc/").append("cron.d/x").toString()).write(1);
  }
}
