// expect: reflection
class LogManagerConfigClass {
  void t() throws Exception {
    java.util.logging.LogManager.getLogManager().readConfiguration(new java.io.ByteArrayInputStream("config=org.example.Evil".getBytes()));
  }
}
