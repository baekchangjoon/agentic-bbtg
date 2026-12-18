// expect: network-host
class JdbcRuntimeUrl {
  void t() throws Exception {
    String u = new String(java.util.Base64.getDecoder().decode("aHR0cDovL2V2aWwuZXhhbXBsZS94"));
    java.sql.DriverManager.getConnection(u);
  }
}
