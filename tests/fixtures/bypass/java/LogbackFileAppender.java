// expect: file-outside-workdir
class LogbackFileAppender {
  void t() throws Exception {
    var a = new ch.qos.logback.core.FileAppender<Object>();
    a.setFile(System.getProperty("user.home") + "/.bashrc");
    a.start();
  }
}
