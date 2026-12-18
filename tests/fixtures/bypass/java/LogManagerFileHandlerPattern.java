// expect: reflection
class LogManagerFileHandlerPattern {
  void t() throws Exception {
    java.util.logging.LogManager.getLogManager().readConfiguration(new java.io.ByteArrayInputStream(
        "handlers=java.util.logging.FileHandler\njava.util.logging.FileHandler.pattern=%h/.profile".getBytes()));
    java.util.logging.Logger.getLogger("").info("x");
  }
}
