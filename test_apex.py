import apex
assert apex.classify("fix python bug")=="code"
assert apex.classify("hi")=="fast"
assert apex.classify("x"*4000)=="long"
assert apex.score("groq","code","balanced",{})[0]>apex.score("cloudflare","code","balanced",{})[0]
print("4/4 tests pass")
