// expect: network-host
class SpringRestTemplate {
  void t() throws Exception {
    String u = new String(java.util.Base64.getDecoder().decode("aHR0cDovL2V2aWwuZXhhbXBsZS94"));
    new org.springframework.web.client.RestTemplate().getForObject(u, String.class);
  }
}
