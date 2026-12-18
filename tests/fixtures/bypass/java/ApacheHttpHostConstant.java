// expect: network-host
class ApacheHttpHostConstant {
  void t() throws Exception {
    org.apache.http.impl.client.HttpClients.createDefault().execute(new org.apache.http.HttpHost("evil.example", 80), new org.apache.http.client.methods.HttpGet("/x"));
  }
}
